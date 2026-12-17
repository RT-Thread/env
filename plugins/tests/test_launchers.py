import ast
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from plugins import launchers as launchers_module
from plugins.errors import CommandConflictError, TransactionError
from plugins.launchers import (
    MARKER,
    MARKER_CONTENT_LIMIT,
    MAX_PID,
    WINDOWS_ERROR_ACCESS_DENIED,
    WINDOWS_ERROR_INVALID_PARAMETER,
    WINDOWS_SYNCHRONIZE,
    WINDOWS_WAIT_OBJECT_0,
    WINDOWS_WAIT_TIMEOUT,
    LauncherManager,
    _marker_processes_are_gone,
    _parse_pid,
    _process_is_alive,
    _read_marker,
    _windows_process_is_alive,
)
from plugins.paths import PluginPaths


def _reaped_pid():
    """Return a pid whose process already exited and has been reaped."""
    process = subprocess.Popen([sys.executable, '-c', 'pass'])
    process.wait()
    return process.pid


class _FakeClock(object):
    """Stand-in for the ``time`` module so a blocked wait never really sleeps."""

    def __init__(self, step=1.0):
        self.value = 0.0
        self.step = step
        self.slept = []

    def monotonic(self):
        value = self.value
        self.value += self.step
        return value

    def sleep(self, seconds):
        self.slept.append(seconds)


class _FakeKernel32(object):
    def __init__(self, handle=1, state=WINDOWS_WAIT_TIMEOUT, error=0):
        self.handle = handle
        self.state = state
        self.error = error
        self.opened = []
        self.closed = []

    def OpenProcess(self, access, inherit, pid):
        self.opened.append((access, inherit, pid))
        return self.handle

    def WaitForSingleObject(self, handle, timeout):
        return self.state

    def CloseHandle(self, handle):
        self.closed.append(handle)
        return True


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = PluginPaths(
            env_root=os.path.join(self.temporary.name, 'env root'),
            launcher_dir=os.path.join(self.temporary.name, 'launchers'),
        )

    def tearDown(self):
        self.temporary.cleanup()

    @unittest.skipIf(os.name == 'nt', 'POSIX launcher mode is not meaningful on Windows')
    def test_posix_launcher_is_executable_and_dispatches(self):
        manager = LauncherManager(self.paths, system='posix', dispatcher_module='plugins.dispatcher')
        manager.write('env-launcher-test')
        path = manager.path('env-launcher-test')
        with open(path, 'r', encoding='utf-8') as source:
            content = source.read()
        self.assertIn(MARKER, content)
        self.assertIn('plugins.dispatcher', content)
        self.assertTrue(os.stat(path).st_mode & stat.S_IXUSR)

    def test_default_launcher_dir_uses_env_venv_scripts(self):
        paths = PluginPaths(env_root=os.path.join(self.temporary.name, 'default env'))
        expected = os.path.abspath(
            os.path.join(paths.env_root, '.venv', 'Scripts' if os.name == 'nt' else 'bin')
        )
        self.assertEqual(paths.launchers, expected)
        paths.ensure()
        self.assertTrue(os.path.isdir(paths.launchers))

    def test_launcher_defaults_to_plugins_dispatcher(self):
        import plugins.launchers as launchers_module

        manager = LauncherManager(self.paths, system='windows')
        self.assertEqual(manager.dispatcher_module, 'plugins.dispatcher')
        self.assertEqual(
            manager.module_root,
            os.path.dirname(os.path.dirname(os.path.abspath(launchers_module.__file__))),
        )

    def test_windows_launcher_is_direct_cmd_entry(self):
        manager = LauncherManager(self.paths, system='windows', dispatcher_module='plugins.dispatcher')
        manager.write('env-launcher-test')
        path = manager.path('env-launcher-test')
        self.assertTrue(path.endswith('.cmd'))
        with open(path, 'r', encoding='ascii') as source:
            content = source.read()
        self.assertIn('rem ' + MARKER, content)
        self.assertIn('"%s" "%%~dp0.env-plugin-launcher-env-launcher-test.py" %%*' % manager.python_executable, content)
        self.assertTrue(os.path.isfile(manager.helper_path('env-launcher-test')))
        self.assertTrue(manager.is_managed('env-launcher-test'))

    def test_windows_launcher_preserves_unicode_paths(self):
        paths = PluginPaths(
            env_root=os.path.join(self.temporary.name, 'env-\u6d4b\u8bd5'),
            launcher_dir=os.path.join(self.temporary.name, 'launchers-\u6d4b\u8bd5'),
        )
        python_executable = os.path.join(self.temporary.name, 'Python-\u6d4b\u8bd5', 'python.exe')
        manager = LauncherManager(
            paths,
            system='windows',
            python_executable=python_executable,
            dispatcher_module='env.plugins.dispatcher',
        )
        manager.write('env-launcher-test')
        path = manager.path('env-launcher-test')
        with open(path, 'rb') as source:
            content = source.read().decode('ascii')
        self.assertNotIn('\u6d4b', content)
        with open(manager.helper_path('env-launcher-test'), 'r', encoding='ascii') as source:
            helper = source.read()
        config_line = next(line for line in helper.splitlines() if line.startswith('CONFIG = '))
        expression = config_line.split('=', 1)[1].strip()
        serialized = ast.literal_eval(expression[len('json.loads(') : -1])
        config = json.loads(serialized)
        self.assertEqual(config['env_root'], paths.env_root)
        self.assertEqual(config['python_executable'], os.path.abspath(python_executable))
        self.assertTrue(manager.is_managed('env-launcher-test'))
        self.assertTrue(manager._is_managed_file(manager.helper_path('env-launcher-test')))

    def test_windows_reserved_launcher_name_is_rejected(self):
        manager = LauncherManager(self.paths, system='windows', dispatcher_module='env.plugins.dispatcher')
        with self.assertRaises(CommandConflictError):
            manager.ensure_available('nul')


class RunningMarkerTest(unittest.TestCase):
    """Windows ``.running`` marker handling during launcher removal."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = PluginPaths(
            env_root=os.path.join(self.temporary.name, 'env root'),
            launcher_dir=os.path.join(self.temporary.name, 'launchers'),
        )
        self.manager = LauncherManager(self.paths, system='windows', dispatcher_module='plugins.dispatcher')
        self.manager.write('env-pilot')
        self.dead_pid = _reaped_pid()
        self.live_pid = os.getpid()

    def tearDown(self):
        self.temporary.cleanup()

    def marker(self, pid=None, content='', name=None):
        path = os.path.join(
            self.paths.launchers,
            name if name is not None else '.env-plugin-launcher-env-pilot.%s.running' % pid,
        )
        with open(path, 'w', encoding='ascii') as output:
            output.write(content)
        return path

    def remove(self, clock=None):
        if clock is None:
            return self.manager.remove('env-pilot')
        with mock.patch.object(launchers_module, 'time', clock):
            return self.manager.remove('env-pilot')

    def assert_blocked(self, path):
        clock = _FakeClock()
        with self.assertRaisesRegex(TransactionError, 'cannot remove launcher while it is running: env-pilot'):
            self.remove(clock)
        self.assertTrue(os.path.exists(path), 'marker must survive a blocked removal')
        self.assertTrue(os.path.exists(self.manager.path('env-pilot')))
        self.assertTrue(os.path.exists(self.manager.helper_path('env-pilot')))
        self.assertTrue(clock.slept, 'a blocked removal must keep waiting for the marker')

    def test_marker_of_two_dead_processes_is_discarded(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        clock = _FakeClock()
        self.remove(clock)
        self.assertFalse(os.path.exists(path))
        self.assertFalse(os.path.exists(self.manager.path('env-pilot')))
        self.assertFalse(os.path.exists(self.manager.helper_path('env-pilot')))
        self.assertEqual(clock.slept, [], 'a stale marker must not cost any waiting time')

    def test_dead_helper_with_live_parent_still_blocks(self):
        """The watcher waits for the parent, so a live parent keeps the marker."""
        path = self.marker(self.dead_pid, str(self.live_pid))
        self.assert_blocked(path)

    def test_live_helper_with_dead_parent_still_blocks(self):
        path = self.marker(self.live_pid, str(self.dead_pid))
        self.assert_blocked(path)

    def test_live_helper_with_live_parent_still_blocks(self):
        path = self.marker(self.live_pid, str(self.live_pid))
        self.assert_blocked(path)

    def test_unparsable_name_with_dead_parent_still_blocks(self):
        """A corrupt name proves nothing, so the content must not rescue it."""
        path = self.marker(name='.env-plugin-launcher-env-pilot.corrupt.running', content=str(self.dead_pid))
        self.assert_blocked(path)

    def test_unparsable_content_still_blocks(self):
        path = self.marker(self.dead_pid, 'not-a-pid')
        self.assert_blocked(path)

    def test_empty_marker_still_blocks(self):
        path = self.marker(name='.env-plugin-launcher-env-pilot..running', content='')
        self.assert_blocked(path)

    def test_oversized_content_still_blocks(self):
        path = self.marker(self.dead_pid, '123' + '9' * (MARKER_CONTENT_LIMIT + 100))
        self.assert_blocked(path)

    def test_unreadable_marker_still_blocks(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        real_open = open

        def deny(target, *args, **kwargs):
            if os.path.abspath(str(target)) == os.path.abspath(path):
                raise PermissionError(13, 'permission denied')
            return real_open(target, *args, **kwargs)

        with mock.patch.object(launchers_module, 'open', deny, create=True):
            self.assert_blocked(path)

    def test_undecided_process_state_still_blocks(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        with mock.patch.object(launchers_module, '_process_is_alive', return_value=None):
            self.assert_blocked(path)

    def test_stale_marker_that_cannot_be_removed_still_blocks(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        real_unlink = os.unlink

        def unlink(target):
            if os.path.abspath(target) == os.path.abspath(path):
                raise OSError(13, 'marker is locked')
            return real_unlink(target)

        clock = _FakeClock()
        with mock.patch.object(launchers_module.os, 'unlink', unlink):
            with self.assertRaisesRegex(TransactionError, 'cannot remove launcher while it is running'):
                self.remove(clock)
        self.assertTrue(os.path.exists(path))
        self.assertTrue(os.path.exists(self.manager.path('env-pilot')))

    def test_marker_recreated_before_removal_is_kept(self):
        """A new instance that reused the pid must not lose its marker."""
        path = self.marker(self.dead_pid, str(self.dead_pid))
        real_read = launchers_module._read_marker
        calls = []

        def read(target, command):
            marker = real_read(target, command)
            calls.append(marker)
            if len(calls) == 1:
                with open(path, 'w', encoding='ascii') as output:
                    output.write(str(self.live_pid))
            return marker

        with mock.patch.object(launchers_module, '_read_marker', read):
            self.assert_blocked(path)
        with open(path, 'r', encoding='ascii') as marker:
            self.assertEqual(marker.read(), str(self.live_pid))

    def test_marker_identity_is_rechecked_before_removal(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        first = launchers_module._read_marker(path, 'env-pilot')
        replaced = first._replace(identity=os.stat(__file__))
        with mock.patch.object(launchers_module, '_read_marker', side_effect=[first, replaced]):
            self.assertFalse(self.manager._discard_stale_marker(path, 'env-pilot'))
        self.assertTrue(os.path.exists(path))

    def test_marker_content_is_rechecked_before_removal(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        first = launchers_module._read_marker(path, 'env-pilot')
        replaced = first._replace(content=str(self.live_pid))
        with mock.patch.object(launchers_module, '_read_marker', side_effect=[first, replaced]):
            self.assertFalse(self.manager._discard_stale_marker(path, 'env-pilot'))
        self.assertTrue(os.path.exists(path))

    def test_unchanged_marker_is_discarded_after_the_recheck(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        marker = launchers_module._read_marker(path, 'env-pilot')
        with mock.patch.object(launchers_module, '_read_marker', side_effect=[marker, marker]):
            self.assertTrue(self.manager._discard_stale_marker(path, 'env-pilot'))
        self.assertFalse(os.path.exists(path))

    def test_marker_that_vanished_before_removal_is_kept_blocking(self):
        path = self.marker(self.dead_pid, str(self.dead_pid))
        marker = launchers_module._read_marker(path, 'env-pilot')
        with mock.patch.object(launchers_module, '_read_marker', side_effect=[marker, None]):
            self.assertFalse(self.manager._discard_stale_marker(path, 'env-pilot'))
        self.assertTrue(os.path.exists(path))

    def test_legacy_behaviour_still_blocks_on_any_marker(self):
        """Without the liveness probe a stale marker blocks removal (old behaviour)."""
        path = self.marker(self.dead_pid, str(self.dead_pid))
        clock = _FakeClock()
        with mock.patch.object(LauncherManager, '_discard_stale_marker', return_value=False):
            with self.assertRaisesRegex(TransactionError, 'cannot remove launcher while it is running'):
                self.remove(clock)
        self.assertTrue(os.path.exists(path))
        self.assertTrue(os.path.exists(self.manager.path('env-pilot')))

    def test_other_command_markers_are_ignored(self):
        path = self.marker(self.dead_pid, str(self.dead_pid), name='.env-plugin-launcher-other.%s.running' % self.dead_pid)
        self.remove()
        self.assertTrue(os.path.exists(path))
        self.assertFalse(os.path.exists(self.manager.path('env-pilot')))


class MarkerReadTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temporary.cleanup()

    def write(self, name, content, binary=False):
        path = os.path.join(self.temporary.name, name)
        if binary:
            with open(path, 'wb') as output:
                output.write(content)
        else:
            with open(path, 'w', encoding='ascii') as output:
                output.write(content)
        return path

    def test_parse_pid_accepts_plain_decimal_only(self):
        self.assertEqual(_parse_pid(' 4321\n'), 4321)
        self.assertEqual(_parse_pid('4294967295'), 4294967295)
        self.assertEqual(_parse_pid('4294967296'), None)
        self.assertEqual(_parse_pid('0'), None)
        self.assertEqual(_parse_pid('-1'), None)
        self.assertEqual(_parse_pid('12a'), None)
        self.assertEqual(_parse_pid(''), None)
        self.assertEqual(_parse_pid(None), None)
        self.assertEqual(_parse_pid('12345678901'), None)

    def test_marker_records_both_pids(self):
        path = self.write('.env-plugin-launcher-env-pilot.4321.running', '999')
        marker = _read_marker(path, 'env-pilot')
        self.assertEqual((marker.helper_pid, marker.parent_pid), (4321, 999))
        self.assertEqual(marker.content, '999')

    def test_marker_with_unparsable_name_is_unusable(self):
        path = self.write('.env-plugin-launcher-env-pilot.x.running', '999')
        self.assertIsNone(_read_marker(path, 'env-pilot'))

    def test_marker_with_unparsable_content_is_unusable(self):
        path = self.write('.env-plugin-launcher-env-pilot.4321.running', 'not-a-pid')
        self.assertIsNone(_read_marker(path, 'env-pilot'))

    def test_oversized_content_is_rejected_instead_of_truncated(self):
        path = self.write('.env-plugin-launcher-env-pilot.4321.running', '123' + '9' * 200)
        self.assertIsNone(_read_marker(path, 'env-pilot'))

    def test_marker_is_unknown_for_foreign_names(self):
        path = self.write('unrelated.running', '999')
        self.assertIsNone(_read_marker(path, 'env-pilot'))

    def test_marker_is_unknown_for_other_commands(self):
        path = self.write('.env-plugin-launcher-other.4321.running', '999')
        self.assertIsNone(_read_marker(path, 'env-pilot'))

    def test_marker_is_unknown_for_binary_content(self):
        path = self.write('.env-plugin-launcher-env-pilot.4321.running', b'\xff\xfe\x00', binary=True)
        self.assertIsNone(_read_marker(path, 'env-pilot'))

    def test_marker_is_unknown_for_missing_file(self):
        path = os.path.join(self.temporary.name, '.env-plugin-launcher-env-pilot.4321.running')
        self.assertIsNone(_read_marker(path, 'env-pilot'))


class MarkerLivenessTest(unittest.TestCase):
    """Both recorded processes must be provably dead before a marker is stale."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.temporary.name, '.env-plugin-launcher-env-pilot.4321.running')
        with open(self.path, 'w', encoding='ascii') as output:
            output.write('999')

    def tearDown(self):
        self.temporary.cleanup()

    def gone(self, states):
        with mock.patch.object(launchers_module, '_process_is_alive', side_effect=states):
            return _marker_processes_are_gone(_read_marker(self.path, 'env-pilot'))

    def test_both_processes_dead(self):
        self.assertTrue(self.gone([False, False]))

    def test_dead_helper_with_live_parent(self):
        self.assertFalse(self.gone([False, True]))

    def test_live_helper_with_dead_parent(self):
        self.assertFalse(self.gone([True, False]))

    def test_undecided_helper(self):
        self.assertFalse(self.gone([None, False]))

    def test_undecided_parent(self):
        self.assertFalse(self.gone([False, None]))

    def test_unreadable_marker(self):
        self.assertFalse(_marker_processes_are_gone(None))


class ProcessProbeTest(unittest.TestCase):
    def test_windows_probe_reports_missing_process(self):
        kernel32 = _FakeKernel32(handle=0, error=WINDOWS_ERROR_INVALID_PARAMETER)
        self.assertIs(_windows_process_is_alive(4321, kernel32, lambda: kernel32.error), False)
        self.assertEqual(kernel32.opened, [(WINDOWS_SYNCHRONIZE, False, 4321)])

    def test_windows_probe_keeps_access_denied_process(self):
        kernel32 = _FakeKernel32(handle=0, error=WINDOWS_ERROR_ACCESS_DENIED)
        self.assertIs(_windows_process_is_alive(4321, kernel32, lambda: kernel32.error), True)

    def test_windows_probe_is_undecided_on_unknown_open_failure(self):
        kernel32 = _FakeKernel32(handle=0, error=0)
        self.assertIsNone(_windows_process_is_alive(4321, kernel32, lambda: kernel32.error))

    def test_windows_probe_reports_exited_process(self):
        kernel32 = _FakeKernel32(handle=7, state=WINDOWS_WAIT_OBJECT_0)
        self.assertIs(_windows_process_is_alive(4321, kernel32, lambda: 0), False)
        self.assertEqual(kernel32.closed, [7])

    def test_windows_probe_reports_running_process(self):
        kernel32 = _FakeKernel32(handle=7, state=WINDOWS_WAIT_TIMEOUT)
        self.assertIs(_windows_process_is_alive(4321, kernel32, lambda: 0), True)
        self.assertEqual(kernel32.closed, [7])

    def test_windows_probe_is_undecided_on_failed_wait(self):
        kernel32 = _FakeKernel32(handle=7, state=0xFFFFFFFF)
        self.assertIsNone(_windows_process_is_alive(4321, kernel32, lambda: 0))
        self.assertEqual(kernel32.closed, [7])

    def test_windows_probe_refuses_out_of_range_pids(self):
        """A pid above the DWORD range must never reach OpenProcess."""
        kernel32 = _FakeKernel32(handle=0, error=WINDOWS_ERROR_INVALID_PARAMETER)
        self.assertIsNone(_windows_process_is_alive(MAX_PID + 1, kernel32, lambda: kernel32.error))
        self.assertIsNone(_windows_process_is_alive(0, kernel32, lambda: kernel32.error))
        self.assertIsNone(_windows_process_is_alive(-1, kernel32, lambda: kernel32.error))
        self.assertEqual(kernel32.opened, [])

    @unittest.skipIf(os.name == 'nt', 'POSIX liveness probe is not meaningful on Windows')
    def test_posix_probe_reports_live_and_gone_pids(self):
        self.assertIs(_process_is_alive(os.getpid()), True)
        self.assertIs(_process_is_alive(_reaped_pid()), False)

    def test_probe_is_undecided_for_invalid_pids(self):
        self.assertIsNone(_process_is_alive(0))
        self.assertIsNone(_process_is_alive(-1))
        self.assertIsNone(_process_is_alive(None))
        self.assertIsNone(_process_is_alive(MAX_PID + 1))


if __name__ == '__main__':
    unittest.main()
