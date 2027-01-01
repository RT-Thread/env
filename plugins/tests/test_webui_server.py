import argparse
from http.cookiejar import CookieJar
from http.client import HTTPConnection
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from cmds import cmd_webui
import env as env_module
from plugins.epack.builder import build_project
from plugins.tests.helpers import EXAMPLES, copy_project, update_manifest
from plugins.webui.server import EnvWebUIRequestHandler, PACKAGE_LIMIT, WebUIServer


REPOSITORY = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENV_SCRIPT = os.path.join(REPOSITORY, 'env.py')


class WebUIServerTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self._market_env = mock.patch.dict(os.environ, {'ENV_PLUGIN_MARKET_URL': ''}, clear=False)
        self._market_env.start()
        os.environ.pop('ENV_PLUGIN_MARKET_URL', None)
        self.server = WebUIServer(
            env_root=os.path.join(self.temporary.name, 'env'),
            workspace=self.temporary.name,
            launcher_dir=os.path.join(self.temporary.name, 'launchers'),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = self.server.url.rstrip('/')
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))

    def tearDown(self):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self._market_env.stop()
        self.temporary.cleanup()

    def request_json(self, path, method='GET', body=None, csrf=True):
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode('utf-8')
            headers['Content-Type'] = 'application/json'
        if method != 'GET':
            headers['Origin'] = self.origin
            headers['Sec-Fetch-Site'] = 'same-origin'
            if csrf:
                headers['X-Env-CSRF'] = self.csrf
        request = Request(self.server.url + path.lstrip('/'), data=data, headers=headers, method=method)
        with self.opener.open(request) as response:
            return response.status, json.loads(response.read().decode('utf-8'))['data']

    def authenticate(self):
        with self.opener.open(self.server.launch_url) as response:
            self.assertIn('RT-Thread Env', response.read().decode('utf-8'))
        _, session = self.request_json('/api/v1/session')
        self.csrf = session['csrf_token']
        return session

    def upload_package(self, package, filename=None):
        with open(package, 'rb') as source:
            content = source.read()
        request = Request(
            self.server.url + 'api/v1/packages',
            data=content,
            headers={
                'Content-Type': 'application/vnd.rt-thread.epack',
                'X-Filename': filename or os.path.basename(package),
                'Origin': self.origin,
                'Sec-Fetch-Site': 'same-origin',
                'X-Env-CSRF': self.csrf,
            },
            method='POST',
        )
        with self.opener.open(request) as response:
            return json.loads(response.read().decode('utf-8'))['data']

    def install_example(self, project, name, update=None):
        directory = os.path.join(self.temporary.name, name)
        copy_project(os.path.join(EXAMPLES, project), directory)
        if update is not None:
            update_manifest(directory, update)
        package = build_project(directory, os.path.join(self.temporary.name, name + '-packages'))
        upload = self.upload_package(package)
        _, plugin = self.request_json(
            '/api/v1/plugins/install',
            method='POST',
            body={'upload_id': upload['upload_id'], 'allow_unsigned': True},
        )
        return plugin

    def test_session_csrf_and_local_package_lifecycle(self):
        with self.assertRaises(HTTPError) as unauthenticated:
            urlopen(self.server.url + 'api/v1/session')
        self.assertEqual(unauthenticated.exception.code, 401)
        session = self.authenticate()
        self.assertEqual(session['frontend_sdk'], '1.0.0')
        self.assertEqual(session['plugin_assets'], {})
        self.assertNotIn('forum_identity', session)
        self.assertEqual(session['market'], {'enabled': False, 'url': '', 'source': None})

        package = os.path.join(
            REPOSITORY,
            'plugins',
            'examples',
            'prebuilt',
            'org.rt-thread.build-insight-1.0.0-py3-none-any.epack',
        )
        build = self.upload_package(package)
        self.assertEqual(build['author']['name'], 'RT-Thread')
        self.assertIn('build output', build['description'])
        self.assertEqual(build['compatibility_issues'], [])
        with self.assertRaises(HTTPError) as denied:
            self.request_json(
                '/api/v1/plugins/install',
                method='POST',
                body={'upload_id': build['upload_id'], 'allow_unsigned': True},
                csrf=False,
            )
        self.assertEqual(denied.exception.code, 403)

        status, installed = self.request_json(
            '/api/v1/plugins/install',
            method='POST',
            body={'upload_id': build['upload_id'], 'allow_unsigned': True},
        )
        self.assertEqual(status, 201)
        self.assertEqual(installed['id'], build['id'])
        _, session = self.request_json('/api/v1/session')
        asset = session['plugin_assets'][build['id']]
        self.assertTrue(asset['base'].startswith('/plugin-assets/'))
        self.assertEqual(asset['backend'], None)
        _, plugins = self.request_json('/api/v1/plugins')
        self.assertEqual(len(plugins), 1)
        self.assertEqual(plugins[0]['compatibility_issues'], [])
        with self.opener.open(self.server.url + 'plugins/org.rt-thread.build-insight/') as response:
            self.assertIn('固件构建分析', response.read().decode('utf-8'))
        asset_url = (
            self.server.url
            + asset['base'].lstrip('/')
            + 'styles.css'
        )
        with urlopen(asset_url) as response:
            self.assertIn(':root', response.read().decode('utf-8'))
        cross_asset_url = asset_url.replace(
            'org.rt-thread.build-insight/',
            'org.example.other/',
        )
        with self.assertRaises(HTTPError) as cross_plugin:
            self.opener.open(cross_asset_url)
        self.assertEqual(cross_plugin.exception.code, 404)

        self.request_json(
            '/api/v1/plugins/org.rt-thread.build-insight/permissions',
            method='PUT',
            body={'permissions': ['process.execute']},
        )
        with self.assertRaises(HTTPError) as missing_permission:
            self.opener.open(self.server.url + 'plugins/org.rt-thread.build-insight/')
        self.assertEqual(missing_permission.exception.code, 409)
        self.request_json(
            '/api/v1/plugins/org.rt-thread.build-insight/permissions',
            method='PUT',
            body={'permissions': ['workspace.read', 'process.execute']},
        )
        upgrade_project = copy_project(
            os.path.join(EXAMPLES, 'build-insight-1.0.0'),
            os.path.join(self.temporary.name, 'build-insight-1.1.0'),
        )
        update_manifest(upgrade_project, lambda data: data.update({'version': '1.1.0'}))
        upgrade_package = build_project(upgrade_project, os.path.join(self.temporary.name, 'packages'))
        upgrade = self.upload_package(upgrade_package)
        _, upgraded = self.request_json(
            '/api/v1/plugins/org.rt-thread.build-insight/upgrade',
            method='POST',
            body={'upload_id': upgrade['upload_id'], 'allow_unsigned': True},
        )
        self.assertEqual(upgraded['version'], '1.1.0')
        _, diagnosis = self.request_json('/api/v1/plugins/org.rt-thread.build-insight/doctor')
        self.assertEqual(diagnosis['status'], 'ok')
        self.request_json(
            '/api/v1/plugins/org.rt-thread.build-insight/enabled',
            method='PUT',
            body={'enabled': False},
        )
        _, disabled = self.request_json('/api/v1/plugins/org.rt-thread.build-insight')
        self.assertFalse(disabled['enabled'])
        self.request_json('/api/v1/plugins/org.rt-thread.build-insight?purge_data=false', method='DELETE')
        _, plugins = self.request_json('/api/v1/plugins')
        self.assertEqual(plugins, [])

    def test_removed_forum_identity_api_is_unavailable(self):
        self.authenticate()
        for method in ('GET', 'PUT'):
            with self.assertRaises(HTTPError) as missing:
                self.request_json(
                    '/api/v1/forum/identity', method=method,
                    body={} if method == 'PUT' else None,
                )
            self.assertEqual(missing.exception.code, 404)

    def test_host_csp_allows_only_documentation_and_local_frames(self):
        self.authenticate()
        with self.opener.open(self.server.url) as response:
            policy = response.headers['Content-Security-Policy']
        frame_sources = next(part.strip() for part in policy.split(';') if part.strip().startswith('frame-src '))
        self.assertEqual(frame_sources, "frame-src 'self' https://www.rt-thread.org")

    def test_local_upload_installs_cli_only_plugin(self):
        self.authenticate()
        project = copy_project(
            os.path.join(EXAMPLES, 'probe-flash-0.9.6'),
            os.path.join(self.temporary.name, 'probe-project'),
        )
        update_manifest(project, lambda data: data['compatibility'].update({'platforms': ['any']}))
        package = build_project(project, os.path.join(self.temporary.name, 'probe-packages'))
        summary = self.upload_package(package, 'probe-flash.epack')
        _, installed = self.request_json(
            '/api/v1/plugins/install',
            method='POST',
            body={'upload_id': summary['upload_id'], 'allow_unsigned': True},
        )
        self.assertEqual(installed['id'], 'org.rt-thread.probe-flash')
        self.assertIsNone(installed['webui'])

    def test_workspace_snapshot_requires_build_inputs(self):
        self.authenticate()
        _, snapshot = self.request_json('/api/v1/workspace')
        self.assertEqual(snapshot['path'], os.path.abspath(self.temporary.name))
        self.assertFalse(snapshot['build_available'])
        self.assertFalse(snapshot['files']['rtconfig'])
        self.assertFalse(snapshot['files']['sconstruct'])
        self.assertIsNone(snapshot['home_document'])

        with self.assertRaises(HTTPError) as rejected:
            self.request_json('/api/v1/build', method='POST', body={})
        self.assertEqual(rejected.exception.code, 400)

    def test_project_documents_and_images_are_authenticated_and_workspace_bounded(self):
        with open(os.path.join(self.temporary.name, 'README.md'), 'w', encoding='utf-8') as output:
            output.write('# README\n')
        with open(os.path.join(self.temporary.name, 'index.md'), 'w', encoding='utf-8') as output:
            output.write('# Home\n![diagram](diagram.svg)\n')
        with open(os.path.join(self.temporary.name, 'diagram.svg'), 'w', encoding='utf-8') as output:
            output.write('<svg xmlns="http://www.w3.org/2000/svg"><a href="README.md"><text>Readme</text></a></svg>')
        for relative in ('api/v1/workspace/document', 'workspace-assets/diagram.svg'):
            with self.subTest(relative=relative), self.assertRaises(HTTPError) as denied:
                urlopen(self.server.url + relative)
            self.assertEqual(denied.exception.code, 401)

        self.authenticate()
        _, snapshot = self.request_json('/api/v1/workspace')
        self.assertEqual(snapshot['home_document'], 'index.md')
        _, document = self.request_json('/api/v1/workspace/document')
        self.assertEqual(document['path'], 'index.md')
        self.assertIn('diagram.svg', document['content'])
        _, readme = self.request_json('/api/v1/workspace/document?path=README.md')
        self.assertEqual(readme['content'], '# README\n')
        with self.opener.open(self.server.url + 'workspace-assets/diagram.svg') as response:
            self.assertEqual(response.headers['Content-Type'], 'image/svg+xml')
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertIn('sandbox;', response.headers['Content-Security-Policy'])
            self.assertNotIn('script-src', response.headers['Content-Security-Policy'])
            self.assertIn('href="README.md"', response.read().decode('utf-8'))
        for relative, status in (
            ('api/v1/workspace/document?path=missing.md', 404),
            ('api/v1/workspace/document?path=../README.md', 400),
            ('workspace-assets/%2e%2e/diagram.svg', 400),
            ('workspace-assets/index.md', 400),
        ):
            with self.subTest(relative=relative), self.assertRaises(HTTPError) as rejected:
                self.opener.open(self.server.url + relative)
            self.assertEqual(rejected.exception.code, status)

    def test_host_policy_allows_document_images_but_not_external_scripts(self):
        self.authenticate()
        with self.opener.open(self.server.url) as response:
            policy = response.headers['Content-Security-Policy']
        self.assertIn("img-src 'self' data: http: https:", policy)
        self.assertIn("script-src 'self';", policy)
        self.assertIn("connect-src 'self';", policy)

    def test_stable_host_assets_are_revalidated(self):
        self.authenticate()
        with self.opener.open(self.server.url + 'assets/index.js') as response:
            self.assertEqual(response.headers['Cache-Control'], 'no-cache')

    def test_webui_launch_requirements_hide_navigation_only(self):
        self.authenticate()
        project = copy_project(
            os.path.join(EXAMPLES, 'build-insight-1.0.0'),
            os.path.join(self.temporary.name, 'requirements-plugin'),
        )
        update_manifest(
            project,
            lambda data: data['webui'].update(
                {
                    'launch_requirements': {
                        'all': [
                            {'type': 'file', 'pattern': 'rtconfig.py'},
                            {
                                'any': [
                                    {'type': 'directory', 'pattern': 'test_*'},
                                    {'type': 'file', 'pattern': 'test_*.md'},
                                ]
                            },
                        ]
                    }
                }
            ),
        )
        package = build_project(project, os.path.join(self.temporary.name, 'requirements-packages'))
        upload = self.upload_package(package)
        self.request_json(
            '/api/v1/plugins/install',
            method='POST',
            body={'upload_id': upload['upload_id'], 'allow_unsigned': True},
        )

        _, plugins = self.request_json('/api/v1/plugins')
        plugin = next(item for item in plugins if item['id'] == 'org.rt-thread.build-insight')
        self.assertFalse(plugin['workspace_ready'])
        self.assertFalse(plugin['launch_requirements_status']['satisfied'])
        with self.opener.open(self.server.url + 'plugins/org.rt-thread.build-insight/') as response:
            self.assertIn('固件构建分析', response.read().decode('utf-8'))

        with open(os.path.join(self.temporary.name, 'rtconfig.py'), 'w', encoding='utf-8') as output:
            output.write('# test\n')
        with open(os.path.join(self.temporary.name, 'test_result.md'), 'w', encoding='utf-8') as output:
            output.write('# test\n')
        _, plugins = self.request_json('/api/v1/plugins')
        plugin = next(item for item in plugins if item['id'] == 'org.rt-thread.build-insight')
        self.assertTrue(plugin['workspace_ready'])

    def test_sidebar_preference_is_saved_and_restored_after_restart(self):
        self.authenticate()
        installed = self.install_example(
            'build-insight-1.0.0',
            'sidebar-preferred',
            lambda data: data['webui'].update({'sidebar': True}),
        )
        plugin_id = 'org.rt-thread.build-insight'
        # The legacy manifest flag no longer controls sidebar placement.
        self.assertFalse(installed['sidebar'])
        self.assertNotIn('sidebar', installed['webui'] or {})

        _, plugins = self.request_json('/api/v1/plugins')
        plugin = next(item for item in plugins if item['id'] == plugin_id)
        self.assertFalse(plugin['sidebar'])

        _, updated = self.request_json(
            '/api/v1/plugins/%s/sidebar' % plugin_id,
            method='PUT',
            body={'sidebar': True},
        )
        self.assertTrue(updated['sidebar'])

        with open(
            os.path.join(self.temporary.name, 'env', 'var', 'plugins', 'state-v1.json'),
            encoding='utf-8',
        ) as source:
            state = json.load(source)
        self.assertTrue(state['plugins'][plugin_id]['sidebar'])

        with self.assertRaises(HTTPError) as invalid:
            self.request_json(
                '/api/v1/plugins/%s/sidebar' % plugin_id,
                method='PUT',
                body={'sidebar': 'yes'},
            )
        self.assertEqual(invalid.exception.code, 400)

        # Recreate the WebUI server on the same Env root to simulate a restart.
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server = WebUIServer(
            env_root=os.path.join(self.temporary.name, 'env'),
            workspace=self.temporary.name,
            launcher_dir=os.path.join(self.temporary.name, 'launchers'),
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = self.server.url.rstrip('/')
        self.opener = build_opener(HTTPCookieProcessor(CookieJar()))
        self.authenticate()

        _, plugins = self.request_json('/api/v1/plugins')
        restored = next(item for item in plugins if item['id'] == plugin_id)
        self.assertTrue(restored['sidebar'])

        _, removed = self.request_json(
            '/api/v1/plugins/%s/sidebar' % plugin_id,
            method='PUT',
            body={'sidebar': False},
        )
        self.assertFalse(removed['sidebar'])

    def test_plugin_workspace_paths_are_independent_and_not_persisted(self):
        self.authenticate()
        self.install_example('build-insight-1.0.0', 'workspace-build')
        self.install_example(
            'quality-gate-1.0.0',
            'workspace-gate',
            lambda data: data['compatibility'].update({'platforms': ['any'], 'architectures': ['any']}),
        )

        build_path = os.path.join(self.temporary.name, 'build-workspace')
        gate_path = os.path.join(self.temporary.name, 'gate-workspace')
        os.makedirs(build_path)
        os.makedirs(gate_path)

        _, build = self.request_json(
            '/api/v1/plugins/org.rt-thread.build-insight/workspace',
            method='PUT',
            body={'path': build_path},
        )
        _, gate = self.request_json(
            '/api/v1/plugins/org.env-community.quality-gate/workspace',
            method='PUT',
            body={'path': gate_path},
        )
        self.assertEqual(build['workspace_path'], build_path)
        self.assertEqual(gate['workspace_path'], gate_path)

        _, workspace = self.request_json('/api/v1/workspace')
        self.assertEqual(workspace['path'], self.temporary.name)

        with open(
            os.path.join(self.temporary.name, 'env', 'var', 'plugins', 'state-v1.json'),
            encoding='utf-8',
        ) as source:
            state = source.read()
        self.assertNotIn(build_path, state)
        self.assertNotIn(gate_path, state)

        _, restored = self.request_json(
            '/api/v1/plugins/org.rt-thread.build-insight/workspace',
            method='PUT',
            body={'path': ''},
        )
        self.assertEqual(restored['workspace_path'], self.temporary.name)

    def test_env_workspace_can_move_for_the_session(self):
        self.authenticate()
        self.install_example('build-insight-1.0.0', 'env-workspace-plugin')
        target = os.path.join(self.temporary.name, 'env-root')
        os.makedirs(target)

        _, workspace = self.request_json('/api/v1/workspace', method='PUT', body={'path': target})
        self.assertEqual(workspace['path'], target)

        _, plugins = self.request_json('/api/v1/plugins')
        plugin = next(item for item in plugins if item['id'] == 'org.rt-thread.build-insight')
        self.assertEqual(plugin['workspace_path'], target)

        with self.assertRaises(HTTPError) as invalid:
            self.request_json(
                '/api/v1/workspace',
                method='PUT',
                body={'path': os.path.join(target, 'missing')},
            )
        self.assertEqual(invalid.exception.code, 400)

    def test_catalog_and_remote_package_sources_are_rejected(self):
        self.authenticate()
        with self.assertRaises(HTTPError) as catalog:
            self.request_json('/api/v1/catalog')
        self.assertEqual(catalog.exception.code, 404)

        for body in (
            {'plugin_id': 'org.rt-thread.build-insight', 'allow_unsigned': True},
            {'url': 'https://plugins.example.invalid/example.epack', 'allow_unsigned': True},
        ):
            with self.subTest(body=body):
                with self.assertRaises(HTTPError) as rejected:
                    self.request_json('/api/v1/plugins/install', method='POST', body=body)
                self.assertEqual(rejected.exception.code, 400)

        for path in (
            '/api/v1/market/status',
            '/api/v1/market/plugins',
            '/api/v1/market/plugins/org.example.hello',
        ):
            with self.subTest(path=path):
                with self.assertRaises(HTTPError) as missing:
                    self.request_json(path)
                self.assertEqual(missing.exception.code, 404)

    def test_configured_market_is_proxied_and_prepared(self):
        package = os.path.join(
            REPOSITORY,
            'plugins',
            'examples',
            'prebuilt',
            'org.rt-thread.build-insight-1.0.0-py3-none-any.epack',
        )
        with open(package, 'rb') as source:
            content = source.read()
        digest = hashlib.sha256(content).hexdigest()
        catalog = {
            'items': [
                {
                    'id': 'org.rt-thread.build-insight',
                    'name': 'Build Insight',
                    'description': 'build output',
                    'latest_version': '1.0.0',
                    'download_count': 3,
                    'capabilities': ['webui'],
                    'status': 'published',
                }
            ],
            'page': 1,
            'page_size': 20,
            'total': 1,
        }
        detail = dict(catalog['items'][0])
        detail['versions'] = [
            {
                'version': '1.0.0',
                'artifacts': [
                    {
                        'id': digest,
                        'sha256': digest,
                        'version': '1.0.0',
                        'filename': os.path.basename(package),
                        'download_url': '/api/v1/artifacts/%s/download' % digest,
                        'compatibility': {
                            'env': '>=2.0.2,<3.0.0',
                            'python': '>=3.6.0,<4.0.0',
                            'implementations': ['cpython'],
                            'abis': ['py3'],
                            'platforms': ['any'],
                            'architectures': ['any'],
                        },
                    }
                ],
            }
        ]
        resolved = {
            'plugin': catalog['items'][0],
            'artifact': detail['versions'][0]['artifacts'][0],
        }

        class FakeMarket(object):
            def __init__(self, *args, **kwargs):
                pass

            def health(self):
                return True

            def list_plugins(self, query=None, sort='updated', page=1, page_size=20):
                self.query = query
                self.sort = sort
                return catalog

            def plugin_detail(self, plugin_id):
                self.plugin_id = plugin_id
                return detail

            def resolve(self, plugin_id):
                self.resolved_id = plugin_id
                return resolved

            def download(self, sha256, destination, filename=None):
                with open(destination, 'wb') as output:
                    output.write(content)
                return {'path': destination, 'sha256': sha256, 'filename': filename}

        env_root = os.path.join(self.temporary.name, 'market-env')
        os.makedirs(os.path.join(env_root, 'var', 'plugins'), exist_ok=True)
        with open(os.path.join(env_root, 'var', 'plugins', 'market.json'), 'w', encoding='utf-8') as output:
            output.write('{"url": "http://127.0.0.1:8800"}\n')
        self.server.shutdown()
        self.thread.join(timeout=2)
        with mock.patch('plugins.webui.server.MarketClient', FakeMarket):
            self.server = WebUIServer(
                env_root=env_root,
                workspace=self.temporary.name,
                launcher_dir=os.path.join(self.temporary.name, 'market-launchers'),
            )
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
            self.origin = self.server.url.rstrip('/')
            self.opener = build_opener(HTTPCookieProcessor(CookieJar()))
            session = self.authenticate()
            self.assertTrue(session['market']['enabled'])
            self.assertEqual(session['market']['url'], 'http://127.0.0.1:8800')
            _, status = self.request_json('/api/v1/market/status')
            self.assertTrue(status['reachable'])
            _, plugins = self.request_json('/api/v1/market/plugins?q=build&sort=downloads')
            self.assertEqual(plugins['items'][0]['action'], 'install')
            _, item = self.request_json('/api/v1/market/plugins/org.rt-thread.build-insight')
            self.assertTrue(item['compatible'])
            self.assertIn('diagnosis', item)
            self.assertEqual(item['diagnosis']['reason_code'], 'ok')
            self.assertNotIn('download_url', item['versions'][0]['artifacts'][0])
            _, prepared = self.request_json(
                '/api/v1/market/plugins/org.rt-thread.build-insight/prepare',
                method='POST',
                body={},
            )
            self.assertEqual(prepared['id'], 'org.rt-thread.build-insight')
            self.assertTrue(prepared['upload_id'])
            _, installed = self.request_json(
                '/api/v1/plugins/install',
                method='POST',
                body={'upload_id': prepared['upload_id'], 'allow_unsigned': True},
            )
            self.assertEqual(installed['id'], 'org.rt-thread.build-insight')

    def test_launch_token_is_one_time(self):
        self.authenticate()
        with self.assertRaises(HTTPError) as repeated:
            build_opener(HTTPCookieProcessor(CookieJar())).open(self.server.launch_url)
        self.assertEqual(repeated.exception.code, 401)

    def test_consumed_launch_url_redirects_authenticated_session(self):
        # The launch URL printed in the terminal can be reopened after the
        # browser already exchanged it (restored tab, history, copied URL).
        # That session must be sent back to the app instead of seeing 401.
        self.authenticate()
        with self.opener.open(self.server.launch_url) as response:
            self.assertEqual(response.geturl(), self.server.url)
            self.assertIn('RT-Thread Env', response.read().decode('utf-8'))
        _, session = self.request_json('/api/v1/session')
        self.assertEqual(session['workspace'], os.path.abspath(self.temporary.name))

    def test_consumed_launch_url_still_rejects_unauthenticated_clients(self):
        self.authenticate()
        with self.assertRaises(HTTPError) as repeated:
            build_opener(HTTPCookieProcessor(CookieJar())).open(self.server.launch_url)
        self.assertEqual(repeated.exception.code, 401)

    def test_unknown_launch_token_is_rejected(self):
        with self.assertRaises(HTTPError) as invalid:
            build_opener(HTTPCookieProcessor(CookieJar())).open(
                self.server.url + '_launch/not-the-token'
            )
        self.assertEqual(invalid.exception.code, 401)

    def test_asset_tokens_are_bound_to_plugin_ids(self):
        first = self.server.application.asset_token_for('org.example.first')
        second = self.server.application.asset_token_for('org.example.second')
        self.assertNotEqual(first, second)
        self.assertEqual(self.server.application.plugin_for_asset_token(first), 'org.example.first')
        self.assertEqual(self.server.application.plugin_for_asset_token(second), 'org.example.second')
        self.assertIsNone(self.server.application.plugin_for_asset_token('invalid-token'))

    def test_plugin_asset_context_exposes_optional_backend_transport(self):
        plugin = {
            'id': 'org.example.service',
            'enabled': True,
            'webui': {'entry': 'frontend/index.html'},
            'service': {'entry': 'package.service:create_service'},
            'missing_required_permissions': [],
        }
        with mock.patch.object(self.server.application, 'installed', return_value=[plugin]):
            context = self.server.application.plugin_asset_context()['org.example.service']
        self.assertTrue(context['base'].startswith('/plugin-assets/'))
        self.assertEqual(
            context['backend'],
            {
                'http_base': context['base'] + 'backend/',
                'websocket_base': context['base'] + 'backend/',
            },
        )

    def test_plugin_asset_context_exposes_image_icon_url(self):
        project = copy_project(
            os.path.join(EXAMPLES, 'quality-gate-1.0.0'),
            os.path.join(self.temporary.name, 'image-icon-server'),
        )

        def configure(data):
            data['compatibility'].update({'platforms': ['any'], 'architectures': ['any']})
            data['webui'].update({'icon': {'type': 'svg', 'path': 'frontend/icon.svg'}})

        update_manifest(project, configure)
        with open(os.path.join(project, 'frontend', 'icon.svg'), 'w', encoding='utf-8') as output:
            output.write('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><circle cx="4" cy="4" r="4"/></svg>')
        package = build_project(project, os.path.join(self.temporary.name, 'image-icon-packages'))
        self.authenticate()
        upload = self.upload_package(package)
        self.request_json(
            '/api/v1/plugins/install',
            method='POST',
            body={'upload_id': upload['upload_id'], 'allow_unsigned': True},
        )
        _, session = self.request_json('/api/v1/session')
        asset = session['plugin_assets']['org.env-community.quality-gate']
        self.assertTrue(asset['icon_url'].endswith('/icon.svg'))
        with self.opener.open(self.server.url + asset['icon_url'].lstrip('/')) as response:
            self.assertEqual(response.headers['Content-Type'], 'image/svg+xml')
            self.assertIn('<svg', response.read().decode('utf-8'))

    @unittest.skipUnless(importlib.util.find_spec('uvicorn'), 'requires uvicorn')
    def test_backend_auth_is_private_to_the_host(self):
        self.authenticate()
        plugin_id = 'org.example.service'
        service = self.server.application.service
        workspace = self.server.application.workspace
        manifest = mock.Mock(version='1.0.0', service={
            'entry': 'example_backend:create', 'health_path': '/health', 'start_timeout': 5,
        })
        with open(os.path.join(self.temporary.name, 'example_backend.py'), 'w') as output:
            output.write("""
import os
assert '_ENV_PLUGIN_BACKEND_TOKEN' not in os.environ

def create(context, host, port):
    # Exercise uvicorn's legacy ASGI 2 adapter as well as the host wrapper.
    def app(scope):
        assert scope['type'] == 'http'
        assert b'x-env-plugin-token' not in dict(scope['headers'])
        async def respond(receive, send):
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'ok'})
        return respond
    return app
""")
        plugin = (None, manifest, self.temporary.name, set())
        with mock.patch.object(service.backend, '_plugin', return_value=plugin):
            port = service.backend_port(plugin_id, workspace)
            for headers in ({}, {'X-Env-Plugin-Token': 'wrong'}):
                connection = HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    connection.request('GET', '/health', headers=headers)
                    response = connection.getresponse()
                    self.assertEqual(response.status, 401)
                    self.assertIn('error', json.loads(response.read()))
                finally:
                    connection.close()

            request = Request(self.server.url + 'plugins/' + plugin_id + '/backend/data',
                              headers={'Origin': self.origin, 'X-Env-Plugin-Token': 'forged'})
            with self.opener.open(request, timeout=5) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b'ok')

            current = service.backend._services[plugin_id]
            self.assertNotIn(current['token'], ' '.join(current['process'].args))
            service.stop_backend(plugin_id)
            service.backend_port(plugin_id, workspace)
            self.assertNotEqual(current['token'], service.backend._services[plugin_id]['token'])

    def test_websocket_proxy_forwards_standard_negotiation_headers(self):
        handler = object.__new__(EnvWebUIRequestHandler)
        handler.headers = {
            'X-Env-Plugin-Token': 'forged',
            'Sec-WebSocket-Key': 'test-key',
            'Sec-WebSocket-Version': '13',
            'Sec-WebSocket-Protocol': 'env.plugin.v1',
            'Sec-WebSocket-Extensions': 'permessage-deflate',
        }
        handler.connection = mock.Mock()
        handler.close_connection = False
        handler._backend_target = mock.Mock(return_value=(4321, 'internal', '/events'))
        upstream = mock.Mock()
        with mock.patch('plugins.webui.server.socket.create_connection', return_value=upstream), mock.patch(
            'plugins.webui.server._read_http_headers', return_value=b'HTTP/1.1 101 Switching Protocols\r\n\r\n'
        ), mock.patch('plugins.webui.server._relay_stream'):
            handler._plugin_websocket_proxy(urlparse('/plugins/org.example.service/backend/events'))
        request = upstream.sendall.call_args[0][0].decode('ascii')
        self.assertIn('X-Env-Plugin-Token: internal\r\n', request)
        self.assertNotIn('forged', request)
        self.assertIn('Sec-WebSocket-Protocol: env.plugin.v1\r\n', request)
        self.assertIn('Sec-WebSocket-Extensions: permessage-deflate\r\n', request)

    def test_plugin_assets_allow_websocket_connections(self):
        package = os.path.join(
            EXAMPLES,
            'build-insight-1.0.0',
        )
        built = build_project(package, os.path.join(self.temporary.name, 'dist'))
        self.authenticate()
        upload = self.upload_package(built)
        self.request_json(
            '/api/v1/plugins/install',
            method='POST',
            body={'upload_id': upload['upload_id'], 'allow_unsigned': True},
        )
        _, session = self.request_json('/api/v1/session')
        asset = session['plugin_assets']['org.rt-thread.build-insight']
        request = Request(self.server.url + asset['base'].lstrip('/') + 'index.html')
        with self.opener.open(request) as response:
            policy = response.headers['Content-Security-Policy']
        self.assertIn('connect-src http://', policy)
        self.assertIn('ws://', policy)
        self.assertIn('wss://', policy)

    def test_launch_target_redirects_to_plugin_view(self):
        self.server.application.initial_plugin = 'org.example.build-insight'
        with self.opener.open(self.server.launch_url) as response:
            self.assertEqual(
                response.geturl(),
                self.server.url + '?plugin=org.example.build-insight',
            )

    def test_shutdown_endpoint_requires_csrf_and_stops_server(self):
        self.authenticate()
        with self.assertRaises(HTTPError) as denied:
            self.request_json('/api/v1/shutdown', method='POST', body={}, csrf=False)
        self.assertEqual(denied.exception.code, 403)

        status, result = self.request_json('/api/v1/shutdown', method='POST', body={})
        self.assertEqual(status, 200)
        self.assertEqual(result, {'status': 'shutting_down'})
        self.thread.join(timeout=2)
        self.assertFalse(self.thread.is_alive())

    def test_lifecycle_disconnect_stops_server(self):
        self.authenticate()
        host, port = self.server.httpd.server_address[:2]
        connection = HTTPConnection(host, port)
        connection.request(
            'GET',
            '/api/v1/lifecycle',
            headers={'Cookie': 'env_webui_session=' + self.server.application.session_token},
        )
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.readline(), b': connected\n')
        response.close()
        connection.close()
        self.thread.join(timeout=4)
        self.assertFalse(self.thread.is_alive())

    def test_lifecycle_reconnect_keeps_server_alive_after_refresh(self):
        self.authenticate()
        host, port = self.server.httpd.server_address[:2]

        def open_lifecycle():
            connection = HTTPConnection(host, port)
            connection.request(
                'GET',
                '/api/v1/lifecycle',
                headers={'Cookie': 'env_webui_session=' + self.server.application.session_token},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.readline(), b': connected\n')
            return connection, response

        first_connection, first_response = open_lifecycle()
        first_response.close()
        first_connection.close()
        second_connection, second_response = open_lifecycle()
        try:
            time.sleep(2.0)
            self.assertTrue(self.thread.is_alive())
        finally:
            second_response.close()
            second_connection.close()
            self.server.shutdown()

    def test_host_and_upload_size_limits_are_enforced(self):
        host, port = self.server.httpd.server_address[:2]
        connection = HTTPConnection(host, port)
        connection.putrequest('GET', '/api/v1/session', skip_host=True)
        connection.putheader('Host', 'attacker.invalid')
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 400)
        connection.close()

        self.authenticate()
        connection = HTTPConnection(host, port)
        connection.putrequest('POST', '/api/v1/packages')
        connection.putheader('Cookie', 'env_webui_session=' + self.server.application.session_token)
        connection.putheader('Origin', self.origin)
        connection.putheader('Sec-Fetch-Site', 'same-origin')
        connection.putheader('X-Env-CSRF', self.csrf)
        connection.putheader('X-Filename', 'oversized.epack')
        connection.putheader('Content-Length', str(PACKAGE_LIMIT + 1))
        connection.endheaders()
        self.assertEqual(connection.getresponse().status, 400)
        connection.close()

    def test_wildcard_listener_accepts_numeric_hosts_and_rejects_dns_names(self):
        remote = WebUIServer(
            env_root=os.path.join(self.temporary.name, 'remote-env'),
            workspace=self.temporary.name,
            host='0.0.0.0',
            launcher_dir=os.path.join(self.temporary.name, 'remote-launchers'),
        )
        thread = threading.Thread(target=remote.serve_forever, daemon=True)
        thread.start()
        try:
            self.assertTrue(remote.remote_access)
            self.assertNotIn('0.0.0.0', remote.launch_url)
            port = remote.httpd.server_address[1]

            connection = HTTPConnection('127.0.0.1', port)
            connection.putrequest('GET', '/api/v1/session', skip_host=True)
            connection.putheader('Host', '192.0.2.10:%d' % port)
            connection.endheaders()
            self.assertEqual(connection.getresponse().status, 401)
            connection.close()

            connection = HTTPConnection('127.0.0.1', port)
            connection.putrequest('GET', '/api/v1/session', skip_host=True)
            connection.putheader('Host', 'attacker.invalid')
            connection.endheaders()
            self.assertEqual(connection.getresponse().status, 400)
            connection.close()
        finally:
            remote.shutdown()
            thread.join(timeout=2)


class WebUICommandTest(unittest.TestCase):
    SSH_ENVIRONMENT = {
        'SSH_CONNECTION': '',
        'SSH_CLIENT': '',
        'SSH_TTY': '',
    }

    @staticmethod
    def parse_webui(*arguments):
        parser = argparse.ArgumentParser()
        commands = parser.add_subparsers()
        cmd_webui.add_parser(commands)
        return parser.parse_args(['webui'] + list(arguments))

    def test_global_aliases_select_wildcard_listener(self):
        self.assertEqual(self.parse_webui().host, '127.0.0.1')
        for option in ('-g', '--global'):
            with self.subTest(option=option):
                self.assertEqual(self.parse_webui(option).host, '0.0.0.0')

    def test_global_alias_conflicts_with_explicit_host(self):
        with mock.patch('sys.stderr', new=io.StringIO()):
            with self.assertRaises(SystemExit) as conflict:
                self.parse_webui('--global', '--host', '127.0.0.1')
        self.assertEqual(conflict.exception.code, 2)

    def test_browser_options_are_mutually_exclusive(self):
        with mock.patch('sys.stderr', new=io.StringIO()):
            with self.assertRaises(SystemExit) as conflict:
                self.parse_webui('--browser', '--no-browser')
        self.assertEqual(conflict.exception.code, 2)

    def test_ssh_session_detection_uses_standard_environment_variables(self):
        self.assertFalse(cmd_webui.is_ssh_session({}))
        for name in cmd_webui.SSH_ENVIRONMENT_VARIABLES:
            with self.subTest(name=name):
                self.assertTrue(cmd_webui.is_ssh_session({name: 'active'}))
                self.assertFalse(cmd_webui.is_ssh_session({name: '   '}))

    def test_command_opens_browser_by_default(self):
        server = mock.Mock(
            url='http://127.0.0.1:49152/',
            launch_url='http://127.0.0.1:49152/_launch/token',
            remote_access=False,
        )
        args = self.parse_webui()
        with mock.patch.dict(os.environ, self.SSH_ENVIRONMENT), mock.patch.object(
            cmd_webui,
            'WebUIServer',
            return_value=server,
        ), mock.patch.object(
            cmd_webui.webbrowser,
            'open',
        ) as open_browser:
            args.func(args)
        open_browser.assert_called_once_with(server.launch_url)
        server.serve_forever.assert_called_once_with()
        server.shutdown.assert_called_once_with()

    def test_global_listener_prints_launch_url_without_opening_browser(self):
        # `webui -g` is shared across the network; the one-time Launch URL is
        # for the remote browser, so the local browser must not consume it.
        server = mock.Mock(
            url='http://192.0.2.10:49152/',
            launch_url='http://192.0.2.10:49152/_launch/token',
            remote_access=True,
        )
        args = self.parse_webui('-g')
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.SSH_ENVIRONMENT), mock.patch.object(
            cmd_webui,
            'WebUIServer',
            return_value=server,
        ), mock.patch.object(cmd_webui.webbrowser, 'open') as open_browser, mock.patch(
            'sys.stdout',
            new=output,
        ):
            args.func(args)
        open_browser.assert_not_called()
        self.assertIn('Launch URL: http://192.0.2.10:49152/_launch/token', output.getvalue())
        server.serve_forever.assert_called_once_with()

    def test_local_listener_does_not_print_consumed_launch_url(self):
        server = mock.Mock(
            url='http://127.0.0.1:49152/',
            launch_url='http://127.0.0.1:49152/_launch/token',
            remote_access=False,
        )
        args = self.parse_webui()
        output = io.StringIO()
        with mock.patch.dict(os.environ, self.SSH_ENVIRONMENT), mock.patch.object(
            cmd_webui,
            'WebUIServer',
            return_value=server,
        ), mock.patch.object(cmd_webui.webbrowser, 'open') as open_browser, mock.patch(
            'sys.stdout',
            new=output,
        ):
            args.func(args)
        open_browser.assert_called_once_with(server.launch_url)
        self.assertIn('Env WebUI: http://127.0.0.1:49152/', output.getvalue())
        self.assertNotIn('Launch URL:', output.getvalue())

    def test_ssh_session_skips_browser_by_default(self):
        server = mock.Mock(
            url='http://192.0.2.10:49152/',
            launch_url='http://192.0.2.10:49152/_launch/token',
            remote_access=True,
        )
        args = self.parse_webui('-g')
        output = io.StringIO()
        with mock.patch.dict(os.environ, {'SSH_CONNECTION': 'client 123 server 22'}, clear=False), mock.patch.object(
            cmd_webui,
            'WebUIServer',
            return_value=server,
        ), mock.patch.object(cmd_webui.webbrowser, 'open') as open_browser, mock.patch(
            'sys.stdout',
            new=output,
        ):
            args.func(args)
        open_browser.assert_not_called()
        self.assertIn('SSH session detected; browser launch skipped.', output.getvalue())
        server.serve_forever.assert_called_once_with()

    def test_browser_option_forces_opening_in_ssh_session(self):
        server = mock.Mock(
            url='http://192.0.2.10:49152/',
            launch_url='http://192.0.2.10:49152/_launch/token',
            remote_access=True,
        )
        args = self.parse_webui('-g', '--browser')
        with mock.patch.dict(os.environ, {'SSH_TTY': '/dev/pts/1'}, clear=False), mock.patch.object(
            cmd_webui,
            'WebUIServer',
            return_value=server,
        ), mock.patch.object(cmd_webui.webbrowser, 'open') as open_browser, mock.patch('builtins.print'):
            args.func(args)
        open_browser.assert_called_once_with(server.launch_url)

    def test_global_command_can_disable_browser(self):
        server = mock.Mock(
            url='http://192.0.2.10:49152/',
            launch_url='http://192.0.2.10:49152/_launch/token',
            remote_access=True,
        )
        args = self.parse_webui('-g', '--no-browser')
        with mock.patch.object(cmd_webui, 'WebUIServer', return_value=server) as server_type, mock.patch.object(
            cmd_webui.webbrowser,
            'open',
        ) as open_browser, mock.patch('builtins.print'):
            args.func(args)
        server_type.assert_called_once_with(
            env_root=args.env_root,
            workspace=args.workspace,
            host='0.0.0.0',
            port=args.port,
        )
        open_browser.assert_not_called()

    def test_plugin_target_is_forwarded_to_server(self):
        server = mock.Mock(
            url='http://127.0.0.1:49152/',
            launch_url='http://127.0.0.1:49152/_launch/token',
            remote_access=False,
        )
        args = self.parse_webui('--plugin', 'org.example.build-insight', '--no-browser')
        with mock.patch.object(cmd_webui, 'WebUIServer', return_value=server) as server_type:
            args.func(args)
        server_type.assert_called_once_with(
            env_root=None,
            workspace=os.getcwd(),
            host='127.0.0.1',
            port=0,
            plugin_id='org.example.build-insight',
        )

    def test_installed_plugin_id_can_be_used_as_positional_target(self):
        args = self.parse_webui('org.example.build-insight')
        with mock.patch.object(cmd_webui, '_is_webui_plugin', return_value=True):
            normalized = cmd_webui._normalize_args(args)
        self.assertEqual(normalized.action, 'run')
        self.assertEqual(normalized.plugin, 'org.example.build-insight')
        self.assertEqual(normalized.workspace, os.getcwd())

    def test_start_status_stop_lifecycle(self):
        temporary = tempfile.TemporaryDirectory()
        env_root = os.path.join(temporary.name, 'env')
        try:
            start = self.parse_webui('start', '--env-root', env_root, '--no-browser', '--port', '0')
            start_output = io.StringIO()
            with mock.patch('sys.stdout', new=start_output):
                self.assertEqual(start.func(start), 0)
            self.assertIn('Env WebUI:', start_output.getvalue())

            status = self.parse_webui('status', '--env-root', env_root)
            status_output = io.StringIO()
            with mock.patch('sys.stdout', new=status_output):
                self.assertEqual(status.func(status), 0)
            self.assertIn('running and online', status_output.getvalue())

            repeated = self.parse_webui('start', '--env-root', env_root, '--no-browser', '--port', '0')
            repeated_output = io.StringIO()
            with mock.patch('sys.stdout', new=repeated_output):
                self.assertEqual(repeated.func(repeated), 0)
            self.assertIn('already running', repeated_output.getvalue())

            stop = self.parse_webui('stop', '--env-root', env_root)
            stop_output = io.StringIO()
            with mock.patch('sys.stdout', new=stop_output):
                self.assertEqual(stop.func(stop), 0)
            self.assertIn('stopped', stop_output.getvalue())

            stopped = self.parse_webui('status', '--env-root', env_root)
            stopped_output = io.StringIO()
            with mock.patch('sys.stdout', new=stopped_output):
                self.assertEqual(stopped.func(stopped), 0)
            self.assertIn('is stopped', stopped_output.getvalue())
        finally:
            cleanup = self.parse_webui('stop', '--env-root', env_root)
            with mock.patch('sys.stdout', new=io.StringIO()):
                cleanup.func(cleanup)
            temporary.cleanup()

    def test_stop_uses_shutdown_token(self):
        state = {
            'version': 1,
            'pid': 4321,
            'url': 'http://127.0.0.1:49152/',
            'launch_url': 'http://127.0.0.1:49152/_launch/token',
            'stop_token': 'stop-token',
            'host': '127.0.0.1',
            'port': 49152,
            'workspace': os.getcwd(),
            'remote_access': False,
            'started_at': 0,
        }
        with mock.patch.object(
            cmd_webui,
            '_current_status',
            side_effect=[('online', state), ('stopped', None)],
        ), mock.patch.object(cmd_webui, '_request_shutdown', return_value=True) as request_shutdown, mock.patch.object(
            cmd_webui,
            '_pid_alive',
            return_value=False,
        ), mock.patch.object(
            cmd_webui,
            '_remove_state',
        ) as remove_state, mock.patch('sys.stdout', new=io.StringIO()):
            self.assertEqual(cmd_webui._stop_background('/tmp/webui-state.json'), 0)
        request_shutdown.assert_called_once_with('http://127.0.0.1:49152/_shutdown/stop-token')
        remove_state.assert_called_once_with('/tmp/webui-state.json')

    def test_start_opens_browser_for_local_service(self):
        temporary = tempfile.TemporaryDirectory()
        env_root = os.path.join(temporary.name, 'env')
        try:
            start = self.parse_webui('start', '--env-root', env_root, '--port', '0')
            with mock.patch.object(cmd_webui, 'is_ssh_session', return_value=False), mock.patch.object(
                cmd_webui.webbrowser, 'open'
            ) as open_browser:
                start.func(start)
            open_browser.assert_called_once()
        finally:
            stop = self.parse_webui('stop', '--env-root', env_root)
            with mock.patch('sys.stdout', new=io.StringIO()):
                stop.func(stop)
            temporary.cleanup()

    def test_background_status_does_not_trust_stale_pid(self):
        temporary = tempfile.TemporaryDirectory()
        env_root = os.path.join(temporary.name, 'env')
        state_path = cmd_webui._state_path(env_root)
        os.makedirs(os.path.dirname(state_path), exist_ok=True)
        process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        try:
            with open(state_path, 'w', encoding='utf-8') as output:
                json.dump(
                    {
                        'version': 1,
                        'pid': process.pid,
                        'url': 'http://127.0.0.1:9/',
                        'launch_url': 'http://127.0.0.1:9/_launch/token',
                        'host': '127.0.0.1',
                        'port': 9,
                        'workspace': temporary.name,
                        'remote_access': False,
                        'started_at': 0,
                    },
                    output,
                    ensure_ascii=True,
                    indent=2,
                    sort_keys=True,
                )
                output.write('\n')
            status, state = cmd_webui._current_status(state_path)
            self.assertEqual(status, 'stopped')
            self.assertIsNone(state)
            self.assertFalse(os.path.exists(state_path))
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            temporary.cleanup()

    def test_standalone_entry_reuses_webui_subcommand(self):
        with mock.patch.object(env_module, 'show_version_warning') as version_warning, mock.patch.object(
            env_module,
            'export_environment_variable',
        ) as export_environment, mock.patch.object(env_module, 'init_logger') as init_logger, mock.patch.object(
            env_module.cmd_webui,
            'main',
        ) as webui_main:
            env_module.webui()
        version_warning.assert_called_once_with()
        export_environment.assert_called_once_with()
        init_logger.assert_called_once_with(env_module.get_env_root())
        webui_main.assert_called_once_with()

    def test_installed_package_context_uses_env_manager_imports(self):
        import importlib.util
        import types

        import file_context_menu
        import plugins.backend
        import plugins.errors
        import plugins.market
        import plugins.service
        import plugins.webui
        import sdk_manager
        import toolchain_manager

        package = types.ModuleType('env')
        package.__path__ = [REPOSITORY]
        aliases = {
            'env': package,
            'env.plugins': sys.modules['plugins'],
            'env.plugins.backend': sys.modules['plugins.backend'],
            'env.plugins.errors': sys.modules['plugins.errors'],
            'env.plugins.market': sys.modules['plugins.market'],
            'env.plugins.service': sys.modules['plugins.service'],
            'env.plugins.webui': sys.modules['plugins.webui'],
            'env.sdk_manager': sdk_manager,
            'env.toolchain_manager': toolchain_manager,
            'env.file_context_menu': file_context_menu,
        }
        with mock.patch.dict(sys.modules, aliases):
            spec = importlib.util.spec_from_file_location(
                'env.plugins.webui.server_test',
                sys.modules['plugins.webui.server'].__file__,
            )
            imported = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(imported)

        self.assertIs(imported.SdkManager, sdk_manager.SdkManager)
        self.assertIs(imported.ToolchainManager, toolchain_manager.ToolchainManager)
        self.assertIs(imported.FileContextMenuManager, file_context_menu.FileContextMenuManager)

    def test_standalone_help_uses_short_program_name(self):
        output = io.StringIO()
        with mock.patch('sys.stdout', new=output):
            with self.assertRaises(SystemExit) as help_exit:
                cmd_webui.main(['--help'])
        self.assertEqual(help_exit.exception.code, 0)
        self.assertIn('usage: webui ', output.getvalue())
        self.assertNotIn('usage: webui webui ', output.getvalue())

    def test_help_lists_global_shortcut(self):
        result = subprocess.run(
            [sys.executable, ENV_SCRIPT, 'webui', '--help'],
            cwd=REPOSITORY,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn('-g, --global', result.stdout)
        self.assertIn('--browser', result.stdout)
        self.assertIn('--no-browser', result.stdout)

    def test_non_ip_hostname_is_rejected(self):
        result = subprocess.run(
            [sys.executable, ENV_SCRIPT, 'webui', '--host', 'attacker.invalid', '--no-browser'],
            cwd=REPOSITORY,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn('loopback address or 0.0.0.0', result.stderr)

    def test_catalog_option_is_not_available(self):
        result = subprocess.run(
            [sys.executable, ENV_SCRIPT, 'webui', '--catalog', 'catalog.json', '--no-browser'],
            cwd=REPOSITORY,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn('unrecognized arguments: --catalog', result.stderr)


if __name__ == '__main__':
    unittest.main()
