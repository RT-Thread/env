import asyncio
import unittest

from plugins.service_runner import _authenticated_app


class BackendAuthTest(unittest.TestCase):
    def dispatch(self, kind, headers=(), extensions=None):
        events = []

        async def send(message):
            events.append(message)

        async def app(scope, receive, send):
            await send(scope)

        scope = {'type': kind, 'headers': headers, 'extensions': extensions or {}}
        asyncio.run(_authenticated_app(app, 'secret')(scope, None, send))
        return events

    def test_rejects_duplicate_credentials(self):
        headers = [(b'x-env-plugin-token', b'secret'), (b'X-Env-Plugin-Token', b'other')]
        self.assertEqual(self.dispatch('http', headers)[0]['status'], 401)

    def test_websocket_denial_before_upgrade(self):
        events = self.dispatch('websocket', extensions={'websocket.http.response': {}})
        self.assertEqual(events[0]['type'], 'websocket.http.response.start')
        self.assertEqual(events[0]['status'], 401)
        self.assertEqual(events[1]['type'], 'websocket.http.response.body')
        self.assertEqual(self.dispatch('websocket')[0]['type'], 'websocket.close')

    def test_only_plugin_headers_reach_websocket(self):
        headers = [(b'origin', b'null'), (b'X-Env-Plugin-Token', b'secret')]
        self.assertEqual(self.dispatch('websocket', headers)[0]['headers'], headers[:1])

    def test_lifespan_passes_through(self):
        self.assertEqual(self.dispatch('lifespan')[0]['type'], 'lifespan')
