"""Regression tests for the host side plugin service runner.

The host runner imports uvicorn directly, so Env must declare uvicorn as one of
its own runtime dependencies; otherwise a clean installation fails to start any
plugin backend service with ``ModuleNotFoundError: No module named 'uvicorn'``.
"""

import os
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from plugins import service_runner


REPOSITORY = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def host_dependencies():
    """Return the [project].dependencies entries of the host pyproject.toml."""
    with open(os.path.join(REPOSITORY, 'pyproject.toml'), 'r', encoding='utf-8') as source:
        content = source.read()
    block = re.search(r'^dependencies\s*=\s*\[(.*?)\]', content, re.DOTALL | re.MULTILINE)
    if block is None:
        raise AssertionError('pyproject.toml does not declare [project].dependencies')
    return re.findall(r'"([^"]+)"', block.group(1))


def requirement_name(requirement):
    return re.split(r'[;<>=!~\[\s]', requirement, 1)[0].strip().lower()


class HostDependencyTest(unittest.TestCase):
    def test_host_metadata_declares_uvicorn_dependency(self):
        names = [requirement_name(item) for item in host_dependencies()]
        self.assertIn('uvicorn', names)

    def test_host_metadata_declares_uvicorn_only_once(self):
        names = [requirement_name(item) for item in host_dependencies()]
        self.assertEqual(names.count('uvicorn'), 1)


class ServiceRunnerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.mkdtemp()
        self.env_root = os.path.join(self.temporary, 'env-root')
        self.workspace = os.path.join(self.temporary, 'workspace')
        os.makedirs(self.env_root)
        os.makedirs(self.workspace)

    def tearDown(self):
        shutil.rmtree(self.temporary, ignore_errors=True)

    def argv(self):
        return [
            '--entry', 'plugins.examples.hello:service',
            '--env-root', self.env_root,
            '--plugin-id', 'org.example.service',
            '--version', '1.0.0',
            '--workspace', self.workspace,
            '--host', '127.0.0.1',
            '--port', '8123',
        ]

    def run_main(self, uvicorn_module):
        service = object()
        entry = mock.Mock(return_value=service)
        with mock.patch.object(service_runner, 'create_runtime_context', return_value=object()), \
                mock.patch.object(service_runner, '_load_entry', return_value=entry), \
                mock.patch.dict(sys.modules, {'uvicorn': uvicorn_module}):
            result = service_runner.main(self.argv())
        entry.assert_called_once()
        return result, entry, service

    def test_missing_uvicorn_reports_actionable_error(self):
        with mock.patch.object(service_runner, 'create_runtime_context', return_value=object()), \
                mock.patch.object(service_runner, '_load_entry', return_value=mock.Mock(return_value=object())), \
                mock.patch.dict(sys.modules, {'uvicorn': None}):
            with self.assertRaises(RuntimeError) as caught:
                service_runner.main(self.argv())
        message = str(caught.exception)
        self.assertIn('uvicorn', message)
        self.assertIn('Env', message)

    def test_service_is_started_with_the_host_uvicorn(self):
        uvicorn = mock.Mock()
        result, _entry, service = self.run_main(uvicorn)
        self.assertEqual(result, 0)
        uvicorn.run.assert_called_once()
        arguments, keywords = uvicorn.run.call_args
        self.assertEqual(list(arguments), [service])
        self.assertEqual(keywords.get('host'), '127.0.0.1')
        self.assertEqual(keywords.get('port'), 8123)
        self.assertEqual(keywords.get('log_level'), 'warning')

    def test_entry_without_asgi_application_is_rejected(self):
        with mock.patch.object(service_runner, 'create_runtime_context', return_value=object()), \
                mock.patch.object(service_runner, '_load_entry', return_value=mock.Mock(return_value=None)), \
                mock.patch.dict(sys.modules, {'uvicorn': mock.Mock()}):
            with self.assertRaisesRegex(TypeError, 'ASGI'):
                service_runner.main(self.argv())


if __name__ == '__main__':
    unittest.main()
